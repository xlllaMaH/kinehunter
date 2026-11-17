import asyncio
import time
from pathlib import Path

import agent.resources as resources
import psutil
import pytest
from agent.resources import DiskGuard, ResourceCollector, read_cgroup_memory
from shared.protocol import ResourceSnapshot

# --- настоящий снимок -----------------------------------------------------------------------


def test_a_real_snapshot_is_complete_and_sane(tmp_path: Path) -> None:
    collector = ResourceCollector(tmp_path)
    time.sleep(0.05)
    snap = collector.snapshot()
    assert isinstance(snap, ResourceSnapshot)
    assert snap.cpu_percent is not None and snap.cpu_percent >= 0
    assert snap.load_avg is not None and len(snap.load_avg) == 3
    assert snap.memory_total and snap.memory_used is not None
    assert 0 <= snap.memory_used <= snap.memory_total
    assert snap.disk_total and snap.disk_used is not None
    assert 0 <= snap.disk_used <= snap.disk_total
    assert snap.swap_total is not None and snap.swap_used is not None
    assert snap.net_bytes_sent is not None and snap.net_bytes_recv is not None
    assert snap.open_files is not None and snap.open_files > 0
    assert snap.uptime_seconds is not None and snap.uptime_seconds >= 0


def test_the_snapshot_fits_the_protocol_and_survives_json(tmp_path: Path) -> None:
    snap = ResourceCollector(tmp_path).snapshot()
    again = ResourceSnapshot.model_validate_json(snap.model_dump_json())
    assert again == snap


def test_uptime_is_the_agent_process_age_and_grows(tmp_path: Path) -> None:
    collector = ResourceCollector(tmp_path)
    first = collector.snapshot().uptime_seconds
    time.sleep(0.1)
    second = collector.snapshot().uptime_seconds
    assert first is not None and second is not None and second > first


def test_the_cpu_baseline_is_set_when_the_collector_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(psutil, "cpu_percent", lambda interval=None: calls.append(interval) or 0.0)
    ResourceCollector(tmp_path)
    assert calls == [None]  # без этого первая цифра в heartbeat была бы заведомо нулевой


def test_the_disk_of_a_storage_that_does_not_exist_yet_is_still_measured(tmp_path: Path) -> None:
    snap = ResourceCollector(tmp_path / "not" / "created" / "yet").snapshot()
    assert snap.disk_total and snap.disk_used is not None


async def test_the_async_snapshot_matches_the_sync_shape(tmp_path: Path) -> None:
    collector = ResourceCollector(tmp_path)
    snap = await asyncio.wait_for(collector.snapshot_async(), timeout=5)
    assert snap.memory_total and snap.uptime_seconds is not None


# --- отказ отдельных метрик -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("function", "fields"),
    [
        ("virtual_memory", ["memory_used", "memory_total"]),
        ("swap_memory", ["swap_used", "swap_total"]),
        ("disk_usage", ["disk_used", "disk_total", "disk_free"]),
        ("net_io_counters", ["net_bytes_sent", "net_bytes_recv"]),
        ("disk_io_counters", ["disk_read_bytes", "disk_write_bytes"]),
        ("getloadavg", ["load_avg"]),
        ("cpu_percent", ["cpu_percent"]),
    ],
)
def test_a_failing_metric_becomes_none_and_the_rest_survive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, function: str, fields: list[str]
) -> None:
    collector = ResourceCollector(tmp_path)

    def broken(*args: object, **kwargs: object) -> None:
        raise PermissionError("no access")

    monkeypatch.setattr(psutil, function, broken)
    snap = collector.snapshot()
    for field in fields:
        assert getattr(snap, field) is None, field
    assert snap.uptime_seconds is not None  # остальное на месте
    assert snap.open_files is not None


def test_a_metric_that_returns_nothing_becomes_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # в контейнерах и на Windows disk_io_counters и net_io_counters бывают пустыми
    collector = ResourceCollector(tmp_path)
    monkeypatch.setattr(psutil, "disk_io_counters", lambda: None)
    monkeypatch.setattr(psutil, "net_io_counters", lambda: None)
    snap = collector.snapshot()
    assert snap.disk_read_bytes is None and snap.net_bytes_sent is None


def test_open_files_fall_back_when_the_platform_has_no_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector = ResourceCollector(tmp_path)

    class NoCounters:
        pass

    monkeypatch.setattr(resources.psutil, "Process", lambda: NoCounters())
    assert collector.snapshot().open_files is None


# --- cgroup ---------------------------------------------------------------------------------


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="ascii")
    return path


def test_the_cgroup_limit_and_usage_are_read(tmp_path: Path) -> None:
    limit = write(tmp_path / "memory.max", "536870912\n")
    used = write(tmp_path / "memory.current", "104857600\n")
    assert read_cgroup_memory(limit, used) == (104_857_600, 536_870_912)


@pytest.mark.parametrize("limit", ["max", "max\n", "", "garbage", "0", "-5"])
def test_no_usable_cgroup_limit_gives_none(tmp_path: Path, limit: str) -> None:
    max_file = write(tmp_path / "memory.max", limit)
    current = write(tmp_path / "memory.current", "1000")
    assert read_cgroup_memory(max_file, current) is None


def test_a_missing_or_broken_cgroup_gives_none(tmp_path: Path) -> None:
    assert read_cgroup_memory(tmp_path / "nope", tmp_path / "nope2") is None
    limit = write(tmp_path / "memory.max", "1000")
    assert read_cgroup_memory(limit, tmp_path / "missing") is None
    assert read_cgroup_memory(limit, write(tmp_path / "bad", "x")) is None
    assert read_cgroup_memory(limit, write(tmp_path / "neg", "-1")) is None


def test_the_container_limit_replaces_the_host_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector = ResourceCollector(tmp_path)
    monkeypatch.setattr(resources, "read_cgroup_memory", lambda: (100, 256 * 1024 * 1024))
    snap = collector.snapshot()
    assert (snap.memory_used, snap.memory_total) == (100, 256 * 1024 * 1024)


def test_without_a_container_limit_the_host_memory_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector = ResourceCollector(tmp_path)
    monkeypatch.setattr(resources, "read_cgroup_memory", lambda: None)
    snap = collector.snapshot()
    assert snap.memory_total == psutil.virtual_memory().total


# --- проверка места (5.22) ------------------------------------------------------------------


def fake_usage(free: int):  # type: ignore[no-untyped-def]
    from collections import namedtuple

    Usage = namedtuple("Usage", "total used free percent")  # noqa: PYI024
    return lambda path: Usage(10_000, 10_000 - free, free, 0.0)


@pytest.mark.parametrize(("free", "low"), [(99, True), (100, False), (101, False), (0, True)])
def test_the_disk_is_low_only_below_the_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, low: bool
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(free))
    guard = DiskGuard(tmp_path, 100)
    assert guard.free_bytes() == free
    assert guard.is_low() is low


def test_an_unknown_disk_state_does_not_stop_the_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(path: str) -> None:
        raise OSError("no disk info")

    monkeypatch.setattr(psutil, "disk_usage", broken)
    guard = DiskGuard(tmp_path, 10**12)
    assert guard.free_bytes() is None
    assert guard.is_low() is False


def test_a_not_yet_created_storage_is_measured_by_its_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def spy(path: str):  # type: ignore[no-untyped-def]
        seen.append(path)
        return fake_usage(500)(path)

    monkeypatch.setattr(psutil, "disk_usage", spy)
    DiskGuard(tmp_path / "later" / "storage", 100).is_low()
    assert seen == [str(tmp_path)]


async def test_the_async_check_gives_the_same_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(5))
    assert await DiskGuard(tmp_path, 100).is_low_async() is True


# --- лимит места агента (STORAGE_LIMIT_MB) ---------------------------------------------------


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def test_directory_size_counts_nested_files_and_ignores_missing(tmp_path: Path) -> None:
    _write(tmp_path / "a.bin", 100)
    _write(tmp_path / "sub" / "deep" / "b.bin", 250)
    assert resources.directory_size(tmp_path) == 350
    assert resources.directory_size(tmp_path / "not" / "here") == 0


def test_without_a_limit_the_disk_is_the_real_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(4_000))
    usage = resources.disk_usage(tmp_path, 0)
    assert usage == resources.DiskUsage(total=10_000, used=6_000, free=4_000)


def test_a_limit_bigger_than_the_disk_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(4_000))
    assert resources.disk_usage(tmp_path, 50_000) == resources.DiskUsage(10_000, 6_000, 4_000)


def test_a_limit_counts_only_the_agents_own_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(9_000))
    _write(tmp_path / "v1.mp4", 1_500)
    _write(tmp_path / "v2.mp4", 500)
    usage = resources.disk_usage(tmp_path, 5_000)
    # диск «5000 байт», из них занято 2000 файлами агента, чужое на диске не в счёте
    assert usage == resources.DiskUsage(total=5_000, used=2_000, free=3_000)


def test_the_real_free_space_still_caps_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(700))
    _write(tmp_path / "v.mp4", 1_000)
    # по лимиту осталось бы 4000, но на настоящем диске свободно только 700
    assert resources.disk_usage(tmp_path, 5_000) == resources.DiskUsage(5_000, 1_000, 700)


def test_files_over_the_limit_leave_no_free_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(9_000))
    _write(tmp_path / "v.mp4", 6_000)
    usage = resources.disk_usage(tmp_path, 5_000)
    assert usage == resources.DiskUsage(5_000, 5_000, 0)


def test_the_guard_stops_blocks_when_the_limit_is_nearly_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(9_000))
    guard = DiskGuard(tmp_path, 1_000, storage_limit_bytes=5_000)
    assert guard.is_low() is False  # свободно 5000 из лимита
    _write(tmp_path / "v.mp4", 4_500)
    assert guard.free_bytes() == 500
    assert guard.is_low() is True


def test_the_snapshot_reports_the_limited_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(psutil, "disk_usage", fake_usage(9_000))
    _write(tmp_path / "v.mp4", 2_000)
    snap = ResourceCollector(tmp_path, storage_limit_bytes=5_000).snapshot()
    assert (snap.disk_total, snap.disk_used, snap.disk_free) == (5_000, 2_000, 3_000)

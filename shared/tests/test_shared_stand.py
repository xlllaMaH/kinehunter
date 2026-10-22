from pathlib import Path
from typing import Any

import yaml

STAND_FILE = Path(__file__).resolve().parents[2] / "stand.yaml"


def _workers() -> list[dict[str, Any]]:
    data = yaml.safe_load(STAND_FILE.read_text(encoding="utf-8"))
    workers: list[dict[str, Any]] = data["workers"]
    return workers


def test_stand_has_three_named_workers() -> None:
    assert [w["name"] for w in _workers()] == ["worker-01", "worker-02", "worker-03"]


def test_stand_threads_per_worker() -> None:
    assert [w["threads"] for w in _workers()] == [16, 32, 64]


def test_stand_total_threads_meet_requirement() -> None:
    assert sum(w["threads"] for w in _workers()) >= 100


def test_only_worker_03_uses_tmpfs() -> None:
    tmpfs = [w["name"] for w in _workers() if w["storage"] == "tmpfs"]
    assert tmpfs == ["worker-03"]

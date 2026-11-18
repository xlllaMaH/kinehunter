from pathlib import Path

import pytest
from coordinator.seed import (
    MIN_PASSWORD_LENGTH,
    SeedError,
    WorkerSpec,
    load_workers,
    read_admin_password,
)

STAND = Path(__file__).resolve().parents[2] / "stand.yaml"


def test_password_comes_from_env() -> None:
    assert read_admin_password({"ADMIN_PASSWORD": "long-enough-1"}) == "long-enough-1"


def test_password_file_wins_and_is_stripped(tmp_path: Path) -> None:
    secret = tmp_path / "admin_password"
    secret.write_text("from-the-file-1\n", encoding="utf-8")
    env = {"ADMIN_PASSWORD": "from-env-1234", "ADMIN_PASSWORD_FILE": str(secret)}
    assert read_admin_password(env) == "from-the-file-1"


@pytest.mark.parametrize("env", [{}, {"ADMIN_PASSWORD": ""}, {"ADMIN_PASSWORD": "short"}])
def test_missing_or_short_password_is_rejected(env: dict[str, str]) -> None:
    with pytest.raises(SeedError):
        read_admin_password(env)


def test_short_password_error_does_not_echo_the_password() -> None:
    with pytest.raises(SeedError) as info:
        read_admin_password({"ADMIN_PASSWORD": "x" * (MIN_PASSWORD_LENGTH - 1)})
    assert "xxxx" not in str(info.value)


def test_unreadable_password_file_is_a_seed_error(tmp_path: Path) -> None:
    with pytest.raises(SeedError, match="ADMIN_PASSWORD_FILE"):
        read_admin_password({"ADMIN_PASSWORD_FILE": str(tmp_path / "missing")})


def test_stand_yaml_gives_the_three_planned_workers() -> None:
    workers = load_workers(STAND)
    assert workers == [
        WorkerSpec("worker-01", 16),
        WorkerSpec("worker-02", 32),
        WorkerSpec("worker-03", 64),
    ]
    assert sum(w.threads for w in workers) >= 100  # требование ТЗ


def write_stand(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "stand.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "text",
    [
        "",
        "workers: []",
        "other: 1",
        "workers:\n  - name: a\n    threads: 0",
        "workers:\n  - name: a\n    threads: many",
        "workers:\n  - name: a\n    threads: true",
        "workers:\n  - threads: 4",
        "workers:\n  - name: ' '\n    threads: 4",
        "workers:\n  - {name: a, threads: 1}\n  - {name: a, threads: 2}",
        "workers: [unclosed",
    ],
)
def test_broken_stand_file_is_rejected(tmp_path: Path, text: str) -> None:
    with pytest.raises(SeedError):
        load_workers(write_stand(tmp_path, text))


def test_missing_stand_file_is_a_seed_error(tmp_path: Path) -> None:
    with pytest.raises(SeedError):
        load_workers(tmp_path / "nope.yaml")


def test_stand_file_none_means_no_workers() -> None:
    assert load_workers(Path("none")) == []

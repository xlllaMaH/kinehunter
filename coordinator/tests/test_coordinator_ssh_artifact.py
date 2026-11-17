"""Артефакт агента для деплоя (9.13)."""

from pathlib import Path

import pytest
from coordinator.ssh.artifact import ArtifactError, load_artifact

REQUIREMENTS = b"httpx==0.28.1 \\n    --hash=sha256:abc\n"


def build(directory: Path, **over: bytes | None) -> Path:
    files: dict[str, bytes | None] = {
        "vd_agent-1.4.2-py3-none-any.whl": b"agent",
        "vd_shared-1.4.2-py3-none-any.whl": b"shared",
        "requirements.txt": REQUIREMENTS,
    } | over
    for name, data in files.items():
        if data is not None:
            (directory / name).write_bytes(data)
    return directory


def test_loads_wheels_requirements_and_the_version(tmp_path: Path) -> None:
    artifact = load_artifact(build(tmp_path))
    assert artifact.version == "1.4.2"
    assert artifact.agent_wheel == "vd_agent-1.4.2-py3-none-any.whl"
    assert set(artifact.wheels) == {
        "vd_agent-1.4.2-py3-none-any.whl",
        "vd_shared-1.4.2-py3-none-any.whl",
    }
    assert artifact.requirements == REQUIREMENTS


def test_digest_changes_with_the_content(tmp_path: Path) -> None:
    first = load_artifact(build(tmp_path)).digest
    (tmp_path / "vd_agent-1.4.2-py3-none-any.whl").write_bytes(b"agent v2")
    assert load_artifact(tmp_path).digest != first


def test_missing_directory_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ArtifactError, match="does not exist"):
        load_artifact(tmp_path / "nope")


@pytest.mark.parametrize(
    "broken",
    [
        {"vd_shared-1.4.2-py3-none-any.whl": None},
        {"requirements.txt": None},
        {"requirements.txt": b"httpx==0.28.1\n"},  # без хешей
    ],
)
def test_incomplete_artifact_is_refused(tmp_path: Path, broken: dict[str, bytes | None]) -> None:
    directory = tmp_path
    files = {
        "vd_agent-1.4.2-py3-none-any.whl": b"a",
        "vd_shared-1.4.2-py3-none-any.whl": b"s",
        "requirements.txt": REQUIREMENTS,
    } | broken
    for name, data in files.items():
        if data is not None:
            (directory / name).write_bytes(data)
    with pytest.raises(ArtifactError):
        load_artifact(directory)
